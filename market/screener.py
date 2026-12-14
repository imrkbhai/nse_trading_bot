"""Natural-language stock screener over TradingView's public scanner (NSE).

A request such as "NIFTY 500 stocks above their 200-day average, RSI under 40, volume up 2x today"
becomes a small JSON spec -- universe, filters, sort, limit -- either from an OpenAI-compatible model
(when SCREENER_LLM_MODEL is set) or from the built-in phrase parser. The spec is validated against a
whitelist before it is turned into a scanner request, so the model never writes the request itself.
Results are a watchlist for research; nothing here places orders.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Callable, Optional

import requests

logger = logging.getLogger(__name__)
SCAN_URL = "https://scanner.tradingview.com/india/scan"
SOURCE = "TradingView scanner (NSE, delayed for some data)"
CRORE = 1e7

# Universes: TradingView index symbol sets (each checked against the scanner).
UNIVERSES = {
    "nifty50": ("NIFTY 50", "SYML:NSE;NIFTY"),
    "next50": ("NIFTY Next 50", "SYML:NSE;NIFTYJR"),
    "nifty100": ("NIFTY 100", "SYML:NSE;CNX100"),
    "nifty200": ("NIFTY 200", "SYML:NSE;CNX200"),
    "nifty500": ("NIFTY 500", "SYML:NSE;CNX500"),
    "midcap100": ("NIFTY Midcap 100", "SYML:NSE;CNXMIDCAP"),
    "midcap150": ("NIFTY Midcap 150", "SYML:NSE;NIFTYMIDCAP150"),
    "smallcap100": ("NIFTY Smallcap 100", "SYML:NSE;CNXSMALLCAP"),
    "smallcap250": ("NIFTY Smallcap 250", "SYML:NSE;NIFTYSMLCAP250"),
    "bank": ("NIFTY Bank", "SYML:NSE;BANKNIFTY"),
    "psubank": ("NIFTY PSU Bank", "SYML:NSE;CNXPSUBANK"),
    "finance": ("NIFTY Financial Services", "SYML:NSE;CNXFINANCE"),
    "it": ("NIFTY IT", "SYML:NSE;CNXIT"),
    "pharma": ("NIFTY Pharma", "SYML:NSE;CNXPHARMA"),
    "auto": ("NIFTY Auto", "SYML:NSE;CNXAUTO"),
    "fmcg": ("NIFTY FMCG", "SYML:NSE;CNXFMCG"),
    "metal": ("NIFTY Metal", "SYML:NSE;CNXMETAL"),
    "realty": ("NIFTY Realty", "SYML:NSE;CNXREALTY"),
    "energy": ("NIFTY Energy", "SYML:NSE;CNXENERGY"),
    "all": ("All NSE stocks", None),
}

# field -> (TradingView column, label, unit scale applied to user values)
FIELDS = {
    "price": ("close", "Price (₹)", 1),
    "change_pct": ("change", "Change today %", 1),
    "volume": ("volume", "Volume", 1),
    "rel_volume": ("relative_volume_10d_calc", "Volume vs 10-day avg (×)", 1),
    "avg_volume_10d": ("average_volume_10d_calc", "10-day avg volume", 1),
    "rsi": ("RSI", "RSI (14)", 1),
    "sma20": ("SMA20", "SMA 20", 1),
    "sma50": ("SMA50", "SMA 50", 1),
    "sma200": ("SMA200", "SMA 200", 1),
    "ema20": ("EMA20", "EMA 20", 1),
    "ema50": ("EMA50", "EMA 50", 1),
    "high_52w": ("price_52_week_high", "52-week high", 1),
    "low_52w": ("price_52_week_low", "52-week low", 1),
    "perf_week": ("Perf.W", "1-week %", 1),
    "perf_month": ("Perf.1M", "1-month %", 1),
    "perf_3m": ("Perf.3M", "3-month %", 1),
    "perf_year": ("Perf.Y", "1-year %", 1),
    "gap_pct": ("gap", "Gap at open %", 1),
    "market_cap_cr": ("market_cap_basic", "Market cap (₹ cr)", CRORE),
    "pe": ("price_earnings_ttm", "P/E (TTM)", 1),
    "adx": ("ADX", "ADX (14)", 1),
    "macd": ("MACD.macd", "MACD", 1),
    "macd_signal": ("MACD.signal", "MACD signal", 1),
    "atr": ("ATR", "ATR (14)", 1),
    "volatility": ("Volatility.D", "Daily volatility %", 1),
}
SERVER_OPS = {">": "greater", "<": "less", ">=": "egreater", "<=": "eless", "between": "in_range"}
OPS = set(SERVER_OPS) | {"within_pct"}
BASE_COLUMNS = ["name", "description", "close", "change", "volume", "relative_volume_10d_calc", "RSI", "sector"]
MAX_LIMIT = 100


class ScreenerError(ValueError):
    pass


# ── Validation ───────────────────────────────────────────────────────────────

def _num(v: Any, what: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ScreenerError(f"{what} must be a number")
    return float(v)


def validate(spec: Any) -> dict:
    """Return a clean spec or raise ScreenerError; anything outside the whitelist is rejected."""
    if not isinstance(spec, dict):
        raise ScreenerError("Spec must be a JSON object")
    universe = str(spec.get("universe") or "nifty500").lower()
    if universe not in UNIVERSES:
        raise ScreenerError(f"Unknown universe {universe!r}")
    filters = spec.get("filters") or []
    if not isinstance(filters, list) or len(filters) > 12:
        raise ScreenerError("filters must be a list of at most 12 conditions")
    clean = []
    for f in filters:
        if not isinstance(f, dict):
            raise ScreenerError("Each filter must be an object")
        field, op, value = f.get("field"), f.get("op"), f.get("value")
        if field not in FIELDS:
            raise ScreenerError(f"Unknown field {field!r}")
        if op not in OPS:
            raise ScreenerError(f"Unknown operator {op!r}")
        if op == "between":
            if not isinstance(value, list) or len(value) != 2:
                raise ScreenerError("between needs [low, high]")
            lo, hi = sorted(_num(x, field) for x in value)
            clean.append({"field": field, "op": op, "value": [lo, hi]})
        elif op == "within_pct":
            if f.get("of") not in FIELDS:
                raise ScreenerError("within_pct needs 'of': a field name")
            pct = _num(value, "within_pct value")
            if not 0 < pct <= 100:
                raise ScreenerError("within_pct value must be 0-100")
            clean.append({"field": field, "op": op, "value": pct, "of": f["of"]})
        elif isinstance(value, str):
            if value not in FIELDS:
                raise ScreenerError(f"Unknown comparison field {value!r}")
            clean.append({"field": field, "op": op, "value": value})
        else:
            clean.append({"field": field, "op": op, "value": _num(value, field)})
    sort = spec.get("sort") or {}
    sort_field = sort.get("field") if isinstance(sort, dict) else None
    if sort_field is not None and sort_field not in FIELDS:
        raise ScreenerError(f"Unknown sort field {sort_field!r}")
    order = (sort.get("order") if isinstance(sort, dict) else None) or "desc"
    if order not in ("asc", "desc"):
        raise ScreenerError("sort order must be asc or desc")
    limit = spec.get("limit", 50)
    limit = int(_num(limit, "limit")) if limit is not None else 50
    return {"universe": universe, "filters": clean,
            "sort": {"field": sort_field or "rel_volume", "order": order},
            "limit": max(1, min(MAX_LIMIT, limit))}


def describe(spec: dict) -> list[str]:
    out = [f"Universe: {UNIVERSES[spec['universe']][0]}"]
    for f in spec["filters"]:
        label = FIELDS[f["field"]][1]
        if f["op"] == "between":
            out.append(f"{label} between {f['value'][0]:g} and {f['value'][1]:g}")
        elif f["op"] == "within_pct":
            out.append(f"{label} within {f['value']:g}% of {FIELDS[f['of']][1]}")
        else:
            v = FIELDS[f["value"]][1] if isinstance(f["value"], str) else f"{f['value']:g}"
            out.append(f"{label} {f['op']} {v}")
    out.append(f"Sorted by {FIELDS[spec['sort']['field']][1]} ({spec['sort']['order']}), top {spec['limit']}")
    return out


# ── Built-in phrase parser ───────────────────────────────────────────────────

_UNIVERSE_WORDS = [
    (r"nifty\s*next\s*50|nifty\s*junior", "next50"), (r"nifty\s*500|\b500\b", "nifty500"),
    (r"nifty\s*200", "nifty200"), (r"nifty\s*100\b", "nifty100"), (r"midcap\s*150", "midcap150"),
    (r"midcap\s*100|mid\s*cap", "midcap100"), (r"smallcap\s*250", "smallcap250"),
    (r"smallcap\s*100|small\s*cap", "smallcap100"), (r"psu\s*bank", "psubank"),
    (r"bank\s*nifty|nifty\s*bank|\bbank(s|ing)?\b", "bank"), (r"financ", "finance"),
    (r"\bit\b|information technology|tech stocks", "it"), (r"pharma", "pharma"), (r"\bauto", "auto"),
    (r"fmcg", "fmcg"), (r"metal", "metal"), (r"realty|real estate", "realty"), (r"energy|power", "energy"),
    (r"nifty\s*50|nifty\b", "nifty50"), (r"all\s*(nse\s*)?stocks|whole market|entire market", "all"),
]
_MA = {"200": "sma200", "50": "sma50", "20": "sma20"}
NUM = r"(-?\d+(?:\.\d+)?)"


def parse_rules(text: str) -> tuple[dict, list[str]]:
    """(spec, notes): a best-effort parse of common screening phrases."""
    t = text.lower().replace("×", "x").replace("–", "-")
    filters, notes = [], []
    universe = next((u for pat, u in _UNIVERSE_WORDS if re.search(pat, t)), "nifty500")

    for m in re.finditer(r"(above|over|below|under)\s+(?:the\s+|their\s+|its\s+)?(200|50|20)[\s-]*"
                         r"(?:(?:day|d)\b\s*(ema|sma|ma|moving average|average)?\b|(ema|sma|ma|dma|moving average)\b)", t):
        side, n = m[1], m[2]
        kind = m[3] or m[4]
        field = ("ema20" if n == "20" else "ema50") if kind == "ema" and n in ("20", "50") else _MA[n]
        filters.append({"field": "price", "op": ">" if side in ("above", "over") else "<", "value": field})
    if m := re.search(r"rsi\s*(?:\(?14\)?)?\s*(?:between|from)\s*" + NUM + r"\s*(?:and|to|-)\s*" + NUM, t):
        filters.append({"field": "rsi", "op": "between", "value": [float(m[1]), float(m[2])]})
    else:
        for m in re.finditer(r"rsi\s*(?:\(?14\)?)?\s*(under|below|less than|<|above|over|greater than|>)\s*" + NUM, t):
            filters.append({"field": "rsi", "op": "<" if m[1] in ("under", "below", "less than", "<") else ">",
                            "value": float(m[2])})
        if re.search(r"\boversold\b", t) and not any(f["field"] == "rsi" for f in filters):
            filters.append({"field": "rsi", "op": "<", "value": 30.0})
        if re.search(r"\boverbought\b", t) and not any(f["field"] == "rsi" for f in filters):
            filters.append({"field": "rsi", "op": ">", "value": 70.0})
    if m := re.search(r"(?:volume|vol)[^.,;]*?" + NUM + r"\s*x|" + NUM + r"\s*x\s*(?:the\s+)?(?:average\s+)?volume"
                      r"|relative volume\s*(?:above|over|>)\s*" + NUM, t):
        filters.append({"field": "rel_volume", "op": ">=", "value": float(next(g for g in m.groups() if g))})
    elif re.search(r"(high|heavy|unusual|big) volume|volume (spike|surge)", t):
        filters.append({"field": "rel_volume", "op": ">=", "value": 2.0})
    for m in re.finditer(r"within\s+" + NUM + r"\s*%\s+of\s+(?:their\s+|its\s+|the\s+)?52[\s-]*week\s+(high|low)", t):
        filters.append({"field": "price", "op": "within_pct", "value": float(m[1]),
                        "of": "high_52w" if m[2] == "high" else "low_52w"})
    if not any(f["op"] == "within_pct" for f in filters):
        if re.search(r"(near|at|close to|new)\s+(?:their\s+|its\s+|a\s+)?52[\s-]*week\s+high", t):
            filters.append({"field": "price", "op": "within_pct", "value": 3.0, "of": "high_52w"})
        if re.search(r"(near|at|close to|new)\s+(?:their\s+|its\s+|a\s+)?52[\s-]*week\s+low", t):
            filters.append({"field": "price", "op": "within_pct", "value": 3.0, "of": "low_52w"})
    if m := re.search(r"(?:up|gain(?:ed|ing)?|rose|rising)\s+(?:more than|over|by|at least)?\s*" + NUM + r"\s*%", t):
        filters.append({"field": "change_pct", "op": ">", "value": float(m[1])})
    if m := re.search(r"(?:down|fell|falling|lost|drop(?:ped)?)\s+(?:more than|over|by|at least)?\s*" + NUM + r"\s*%", t):
        filters.append({"field": "change_pct", "op": "<", "value": -abs(float(m[1]))})
    if m := re.search(r"(?:price|trading|priced)\s*(?:under|below|less than|<)\s*(?:rs\.?|₹|inr)?\s*" + NUM, t):
        filters.append({"field": "price", "op": "<", "value": float(m[1])})
    if m := re.search(r"(?:price|trading|priced)\s*(?:above|over|more than|>)\s*(?:rs\.?|₹|inr)?\s*" + NUM, t):
        filters.append({"field": "price", "op": ">", "value": float(m[1])})
    if m := re.search(r"p/?e\s*(?:ratio\s*)?(under|below|less than|<|above|over|>)\s*" + NUM, t):
        filters.append({"field": "pe", "op": "<" if m[1] in ("under", "below", "less than", "<") else ">",
                        "value": float(m[2])})
    if m := re.search(r"market\s*cap\w*\s*(above|over|more than|>|under|below|less than|<)\s*(?:rs\.?|₹)?\s*"
                      + NUM + r"\s*(k|thousand)?\s*(?:cr|crore)", t):
        v = float(m[2]) * (1000 if m[3] else 1)
        filters.append({"field": "market_cap_cr", "op": ">" if m[1] in ("above", "over", "more than", ">") else "<",
                        "value": v})
    if m := re.search(r"adx\s*(above|over|>|under|below|<)\s*" + NUM, t):
        filters.append({"field": "adx", "op": ">" if m[1] in ("above", "over", ">") else "<", "value": float(m[2])})
    if re.search(r"gap(ped)?\s*up", t):
        filters.append({"field": "gap_pct", "op": ">", "value": 1.0})
    if re.search(r"gap(ped)?\s*down", t):
        filters.append({"field": "gap_pct", "op": "<", "value": -1.0})
    if re.search(r"macd\s*(above|over|crossed above|bullish)", t):
        filters.append({"field": "macd", "op": ">", "value": "macd_signal"})
    if re.search(r"macd\s*(below|under|crossed below|bearish)", t):
        filters.append({"field": "macd", "op": "<", "value": "macd_signal"})
    if m := re.search(r"(?:up|gained|rose)\s+" + NUM + r"\s*%\s+(?:this|in a|over the last|past)?\s*(week|month)", t):
        filters.append({"field": "perf_week" if m[2] == "week" else "perf_month", "op": ">", "value": float(m[1])})
        filters = [f for f in filters if not (f["field"] == "change_pct" and f["value"] == float(m[1]))]

    sort = {"field": "rel_volume", "order": "desc"}
    if re.search(r"(top|biggest)\s*(\d+\s*)?(gainers|movers up)|most gained", t):
        sort = {"field": "change_pct", "order": "desc"}
    elif re.search(r"(top|biggest)\s*(\d+\s*)?losers", t):
        sort = {"field": "change_pct", "order": "asc"}
    elif re.search(r"\bgainers\b", t):
        sort = {"field": "change_pct", "order": "desc"}
    elif re.search(r"\blosers\b", t):
        sort = {"field": "change_pct", "order": "asc"}
    elif any(f["field"] == "rsi" and f["op"] in ("<", "between") for f in filters):
        sort = {"field": "rsi", "order": "asc"}
    limit = int(m[1]) if (m := re.search(r"top\s+(\d{1,3})", t)) else 50
    if not filters:
        notes.append("No filters recognised; showing the universe sorted by relative volume.")
    return {"universe": universe, "filters": filters, "sort": sort, "limit": limit}, notes


# ── Optional AI translation ──────────────────────────────────────────────────

def _llm_settings() -> Optional[dict]:
    from market.llm import settings
    return settings()


def _system_prompt() -> str:
    fields = "; ".join(f"{k} = {v[1]}" for k, v in FIELDS.items())
    unis = ", ".join(UNIVERSES)
    return (
        "You translate an Indian (NSE) stock-screening request into JSON and nothing else.\n"
        'Schema: {"universe": one of [' + unis + '], "filters": [{"field": F, "op": OP, "value": V}], '
        '"sort": {"field": F, "order": "asc"|"desc"}, "limit": 1-100}\n'
        f"Fields F: {fields}.\n"
        'OP is one of ">", "<", ">=", "<=", "between", "within_pct". V is a number, a field name (to compare '
        'two fields, e.g. price > sma200), [low, high] for between, or for within_pct a percentage with an extra '
        '"of": field (e.g. price within 5% of high_52w). market_cap_cr is in rupees crore. '
        "Use only these fields and operators. Default universe nifty500, default sort rel_volume desc, limit 50. "
        "If something cannot be expressed, leave it out. Output only the JSON object."
    )


def parse_llm(text: str, post: Callable = requests.post) -> dict:
    from market.llm import LLMError, chat_json
    try:
        return chat_json(_system_prompt(), text, post=post)
    except LLMError as exc:
        raise ScreenerError(str(exc)) from exc


def interpret(text: str, mode: str = "auto", post: Callable = requests.post) -> dict:
    """{spec, description, engine, notes} for a request; falls back to the phrase parser."""
    text = (text or "").strip()
    if not text or len(text) > 500:
        raise ScreenerError("Describe the screen in 1-500 characters")
    notes = []
    if mode in ("auto", "ai") and _llm_settings() is not None:
        try:
            spec = validate(parse_llm(text, post))
            return {"spec": spec, "description": describe(spec), "engine": f"AI ({_llm_settings()['model']})",
                    "notes": notes}
        except (ScreenerError, ValueError, KeyError, requests.RequestException) as exc:
            logger.info("Screener AI translation failed: %s", exc)
            notes.append(f"AI translation failed ({exc}); used the built-in parser instead.")
    elif mode == "ai":
        notes.append("No AI model configured (SCREENER_LLM_MODEL); used the built-in parser.")
    raw, more = parse_rules(text)
    spec = validate(raw)
    return {"spec": spec, "description": describe(spec), "engine": "Built-in phrase parser", "notes": notes + more}


# ── Scanner ──────────────────────────────────────────────────────────────────

def build_request(spec: dict) -> dict:
    server, local = [], []
    for f in spec["filters"]:
        col = FIELDS[f["field"]][0]
        scale = FIELDS[f["field"]][2]
        if f["op"] == "within_pct":
            local.append(f)
            continue
        if isinstance(f["value"], str):
            right: Any = FIELDS[f["value"]][0]
        elif f["op"] == "between":
            right = [f["value"][0] * scale, f["value"][1] * scale]
        else:
            right = f["value"] * scale
        server.append({"left": col, "operation": SERVER_OPS[f["op"]], "right": right})
    used = {FIELDS[f["field"]][0] for f in spec["filters"]} | {FIELDS[f["of"]][0] for f in local} | \
           {FIELDS[f["value"]][0] for f in spec["filters"] if isinstance(f["value"], str)}
    columns = BASE_COLUMNS + sorted(used - set(BASE_COLUMNS) | {FIELDS[spec["sort"]["field"]][0]} - set(BASE_COLUMNS))
    body: dict = {"columns": columns, "filter": server + [{"left": "type", "operation": "equal", "right": "stock"}],
                  "sort": {"sortBy": FIELDS[spec["sort"]["field"]][0], "sortOrder": spec["sort"]["order"]},
                  # Local within_pct checks need extra rows to filter from.
                  "range": [0, 500 if local else spec["limit"]]}
    symbolset = UNIVERSES[spec["universe"]][1]
    if symbolset:
        body["symbols"] = {"symbolset": [symbolset]}
    else:
        body["filter"].append({"left": "exchange", "operation": "equal", "right": "NSE"})
        body["markets"] = ["india"]
    return {"body": body, "local": local, "columns": columns}


def run(spec: dict, post: Callable = requests.post) -> dict:
    req = build_request(spec)
    resp = post(SCAN_URL, json=req["body"], timeout=25)
    resp.raise_for_status()
    payload = resp.json()
    rows = []
    for item in payload.get("data") or []:
        d = dict(zip(req["columns"], item.get("d") or []))
        ok = True
        for f in req["local"]:
            a, b = d.get(FIELDS[f["field"]][0]), d.get(FIELDS[f["of"]][0])
            if a is None or not b or abs(a / b - 1) * 100 > f["value"]:
                ok = False
                break
        if ok:
            rows.append({"ticker": item.get("s"), "symbol": d.get("name"), **d})
        if len(rows) >= spec["limit"]:
            break
    shown = [c for c in req["columns"] if c not in ("name", "description", "sector")]
    labels = {FIELDS[k][0]: FIELDS[k][1] for k in FIELDS}
    return {"rows": rows, "matched": payload.get("totalCount"), "columns": [{"key": c, "label": labels.get(c, c)} for c in shown],
            "source": SOURCE}
