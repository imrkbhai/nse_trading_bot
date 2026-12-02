"""NSE sector heatmap: index level from Fyers, member stocks from TradingView's scanner.

Members come from NSE's official index files (cached on disk for a day, so a
failed download falls back to the last good list). All member quotes arrive in
one TradingView request, so the heatmap costs no extra Fyers API calls: the
index levels ride along in the India market service's existing quote batch.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional

import requests

from market.india_market import IST

logger = logging.getLogger(__name__)

NSE_LIST_URL = "https://nsearchives.nseindia.com/content/indices/{}"
TV_SCAN_URL = "https://scanner.tradingview.com/india/scan"
TV_COLUMNS = ["close", "change", "volume"]
CACHE_FILE = Path(__file__).resolve().parent.parent / "db" / "heatmap_members.json"
MEMBERS_MAX_AGE = 24 * 3600
QUOTES_TTL = 15


@dataclass(frozen=True)
class Basket:
    key: str
    label: str
    index_symbol: str      # Fyers index symbol
    members_file: str      # NSE constituent CSV
    main: bool = False


# Every Fyers symbol is in its public NSE_CM master; every file downloads from nsearchives.
BASKETS: List[Basket] = [
    Basket("nifty50", "NIFTY 50", "NSE:NIFTY50-INDEX", "ind_nifty50list.csv", main=True),
    Basket("banknifty", "BANK NIFTY", "NSE:NIFTYBANK-INDEX", "ind_niftybanklist.csv", main=True),
    Basket("finserv", "NIFTY FIN SERV", "NSE:FINNIFTY-INDEX", "ind_niftyfinancelist.csv"),
    Basket("pvtbank", "NIFTY PVT BANK", "NSE:NIFTYPVTBANK-INDEX", "ind_nifty_privatebanklist.csv"),
    Basket("psubank", "NIFTY PSU BANK", "NSE:NIFTYPSUBANK-INDEX", "ind_niftypsubanklist.csv"),
    Basket("finserv2550", "NIFTY FIN SERV 25/50", "NSE:NIFTYFINSRV2550-INDEX", "ind_niftyfinancialservices25-50list.csv"),
    Basket("it", "NIFTY IT", "NSE:NIFTYIT-INDEX", "ind_niftyitlist.csv"),
    Basket("auto", "NIFTY AUTO", "NSE:NIFTYAUTO-INDEX", "ind_niftyautolist.csv"),
    Basket("pharma", "NIFTY PHARMA", "NSE:NIFTYPHARMA-INDEX", "ind_niftypharmalist.csv"),
    Basket("healthcare", "NIFTY HEALTHCARE", "NSE:NIFTYHEALTHCARE-INDEX", "ind_niftyhealthcarelist.csv"),
    Basket("fmcg", "NIFTY FMCG", "NSE:NIFTYFMCG-INDEX", "ind_niftyfmcglist.csv"),
    Basket("metal", "NIFTY METAL", "NSE:NIFTYMETAL-INDEX", "ind_niftymetallist.csv"),
    Basket("energy", "NIFTY ENERGY", "NSE:NIFTYENERGY-INDEX", "ind_niftyenergylist.csv"),
    Basket("oilgas", "NIFTY OIL & GAS", "NSE:NIFTYOILANDGAS-INDEX", "ind_niftyoilgaslist.csv"),
    Basket("realty", "NIFTY REALTY", "NSE:NIFTYREALTY-INDEX", "ind_niftyrealtylist.csv"),
    Basket("media", "NIFTY MEDIA", "NSE:NIFTYMEDIA-INDEX", "ind_niftymedialist.csv"),
    Basket("infra", "NIFTY INFRA", "NSE:NIFTYINFRA-INDEX", "ind_niftyinfralist.csv"),
    Basket("consdur", "NIFTY CONSUMER DUR", "NSE:NIFTYCONSRDURBL-INDEX", "ind_niftyconsumerdurableslist.csv"),
    Basket("consumption", "NIFTY CONSUMPTION", "NSE:NIFTYCONSUMPTION-INDEX", "ind_niftyconsumptionlist.csv"),
    Basket("defence", "NIFTY DEFENCE", "NSE:NIFTYINDDEFENCE-INDEX", "ind_niftyindiadefence_list.csv"),
    Basket("mnc", "NIFTY MNC", "NSE:NIFTYMNC-INDEX", "ind_niftymnclist.csv"),
    Basket("commodities", "NIFTY COMMODITIES", "NSE:NIFTYCOMMODITIES-INDEX", "ind_niftycommoditieslist.csv"),
    Basket("cpse", "NIFTY CPSE", "NSE:NIFTYCPSE-INDEX", "ind_niftycpselist.csv"),
    Basket("pse", "NIFTY PSE", "NSE:NIFTYPSE-INDEX", "ind_niftypselist.csv"),
    Basket("services", "NIFTY SERVICES", "NSE:NIFTYSERVSECTOR-INDEX", "ind_niftyservicelist.csv"),
    Basket("manufacturing", "NIFTY INDIA MFG", "NSE:NIFTYINDIAMFG-INDEX", "ind_niftyindiamanufacturing_list.csv"),
    Basket("digital", "NIFTY INDIA DIGITAL", "NSE:NIFTYINDDIGITAL-INDEX", "ind_niftyindiadigital_list.csv"),
    Basket("tourism", "NIFTY INDIA TOURISM", "NSE:NIFTYINDTOURISM-INDEX", "ind_niftyindiatourism_list.csv"),
    Basket("housing", "NIFTY CORE HOUSING", "NSE:NIFTYCOREHOUSING-INDEX", "ind_niftycorehousing_list.csv"),
    Basket("mobility", "NIFTY MOBILITY", "NSE:NIFTYMOBILITY-INDEX", "ind_niftymobility_list.csv"),
    Basket("midcap50", "NIFTY MIDCAP 50", "NSE:NIFTYMIDCAP50-INDEX", "ind_niftymidcap50list.csv"),
]

INDEX_SYMBOLS = [b.index_symbol for b in BASKETS]


def tv_ticker(nse_symbol: str) -> str:
    """NSE symbol -> TradingView scanner ticker (BAJAJ-AUTO -> NSE:BAJAJ_AUTO; M&M stays M&M)."""
    return "NSE:" + nse_symbol.replace("-", "_")


def parse_members(csv_text: str) -> List[dict]:
    rows = csv.DictReader(io.StringIO(csv_text.strip()))
    out = []
    for row in rows:
        row = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
        if row.get("Symbol"):
            out.append({"symbol": row["Symbol"], "name": row.get("Company Name") or row["Symbol"]})
    return out


def fetch_tv_quotes(tickers: List[str], post: Callable = requests.post) -> Dict[str, dict]:
    resp = post(TV_SCAN_URL, json={"symbols": {"tickers": tickers, "query": {"types": []}}, "columns": TV_COLUMNS},
                timeout=15)
    resp.raise_for_status()
    return {row["s"]: dict(zip(TV_COLUMNS, row["d"])) for row in resp.json().get("data") or []}


def _num(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def build_heatmap(members: Dict[str, List[dict]], stock_quotes: Dict[str, dict],
                  index_quotes: Dict[str, dict]) -> List[dict]:
    """One tile per basket: index level + % change (Fyers), advancers/decliners and member tiles (TradingView)."""
    tiles = []
    for b in BASKETS:
        stocks = []
        for m in members.get(b.key, []):
            q = stock_quotes.get(tv_ticker(m["symbol"])) or {}
            ltp, chg = _num(q.get("close")), _num(q.get("change"))
            if ltp is None or chg is None:
                continue
            stocks.append({"symbol": m["symbol"], "name": m["name"], "ltp": ltp, "change_pct": round(chg, 2),
                           "volume": _num(q.get("volume"))})
        if not stocks:
            continue
        stocks.sort(key=lambda s: s["change_pct"], reverse=True)
        iq = index_quotes.get(b.index_symbol) or {}
        level, chg = _num(iq.get("ltp")), _num(iq.get("change_pct"))
        source = "index"
        if level is None or chg is None:   # no Fyers quote: equal-weight average of the members
            level, chg, source = None, sum(s["change_pct"] for s in stocks) / len(stocks), "members"
        tiles.append({
            "key": b.key, "label": b.label, "main": b.main, "symbol": b.index_symbol, "source": source,
            "ltp": level, "change_pct": round(chg, 2),
            "advances": sum(s["change_pct"] > 0 for s in stocks),
            "declines": sum(s["change_pct"] < 0 for s in stocks),
            "stocks": stocks,
        })
    return tiles


class HeatmapService:
    def __init__(self, index_quotes: Callable[[], Dict[str, dict]], market_open: Callable[[], bool],
                 get: Callable = requests.get, fetch_quotes: Callable = fetch_tv_quotes,
                 cache_file: Optional[Path] = CACHE_FILE):
        self._index_quotes = index_quotes
        self._market_open = market_open
        self._get = get
        self._fetch_quotes = fetch_quotes
        self._cache_file = cache_file
        self._lock = threading.Lock()
        self._members: Dict[str, List[dict]] = {}
        self._members_at = 0.0
        self._result: Optional[dict] = None
        self._result_at = 0.0

    def _load_members(self) -> Dict[str, List[dict]]:
        if self._members and time.time() - self._members_at < MEMBERS_MAX_AGE:
            return self._members
        cached = {}
        if self._cache_file and self._cache_file.exists():
            try:
                data = json.loads(self._cache_file.read_text(encoding="utf-8"))
                cached = data.get("members", {})
                if time.time() - float(data.get("saved", 0)) < MEMBERS_MAX_AGE and len(cached) == len(BASKETS):
                    self._members, self._members_at = cached, float(data["saved"])
                    return self._members
            except (OSError, ValueError, KeyError):
                logger.warning("Heatmap member cache unreadable; downloading again")
        members = {}
        for b in BASKETS:
            try:
                resp = self._get(NSE_LIST_URL.format(b.members_file), headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
                resp.raise_for_status()
                rows = parse_members(resp.text)
            except Exception as exc:
                logger.warning("Heatmap: could not download %s (%s)", b.members_file, exc)
                rows = []
            members[b.key] = rows or cached.get(b.key, [])
        self._members, self._members_at = members, time.time()
        if self._cache_file and all(members.values()):
            try:
                self._cache_file.parent.mkdir(parents=True, exist_ok=True)
                self._cache_file.write_text(json.dumps({"saved": self._members_at, "members": members}), encoding="utf-8")
            except OSError as exc:
                logger.warning("Heatmap: could not save member cache: %s", exc)
        return members

    def universe(self) -> List[dict]:
        """Every stock in any basket, once each."""
        with self._lock:
            members = self._load_members()
        seen = {}
        for rows in members.values():
            for m in rows:
                seen.setdefault(m["symbol"], m)
        return list(seen.values())

    def snapshot(self) -> dict:
        with self._lock:
            if self._result and time.monotonic() - self._result_at < QUOTES_TTL:
                return self._result
            try:
                members = self._load_members()
                tickers = sorted({tv_ticker(m["symbol"]) for rows in members.values() for m in rows})
                quotes = self._fetch_quotes(tickers)
                tiles = build_heatmap(members, quotes, self._index_quotes())
                result = {"status": "ok", "message": "", "updated": datetime.now(IST).isoformat(),
                          "market_open": bool(self._market_open()), "tiles": tiles}
            except Exception as exc:
                logger.warning("Heatmap refresh failed: %s", exc)
                if self._result:   # keep the last good map on screen
                    return dict(self._result, status="stale", message=f"Live update failed: {exc}")
                return {"status": "error", "message": f"Heatmap unavailable: {exc}", "tiles": []}
            self._result, self._result_at = result, time.monotonic()
            return result
