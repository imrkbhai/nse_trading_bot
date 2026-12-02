"""Paper trading with risk limits.

Every tracked signal is turned into a simulated trade: sized from the risk budget (capital x risk %),
checked against the open-trade, trades-per-day and daily-loss limits, then closed with the P&L the
outcome tracker records for the signal. Costs (brokerage and slippage) are deducted so the result is
closer to what a real account would show. Nothing here places an order.
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional, Tuple
from zoneinfo import ZoneInfo

from performance import risk_metrics
from signals import committee
from storage.signal_store import FNO_SOURCES, SignalStore, risk_per_unit

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")


def _parse(value) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_trades (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id     INTEGER UNIQUE NOT NULL,
    day           TEXT NOT NULL,
    opened_at     TEXT NOT NULL,
    symbol        TEXT,
    source        TEXT,
    side          TEXT,
    entry         REAL,
    stop_loss     REAL,
    target        REAL,
    qty           INTEGER NOT NULL DEFAULT 0,
    risk_inr      REAL NOT NULL DEFAULT 0,
    status        TEXT NOT NULL,
    reject_reason TEXT,
    outcome       TEXT,
    exit_price    REAL,
    closed_at     TEXT,
    gross_pnl     REAL,
    costs         REAL,
    net_pnl       REAL,
    committee_score   REAL,
    committee_verdict TEXT,
    committee         TEXT
);
CREATE INDEX IF NOT EXISTS ix_paper_day ON paper_trades(day);
CREATE INDEX IF NOT EXISTS ix_paper_status ON paper_trades(status);
"""

_COMMITTEE_COLUMNS = (("committee_score", "REAL"), ("committee_verdict", "TEXT"), ("committee", "TEXT"))


@dataclass
class RiskLimits:
    capital: float = 100000.0
    risk_pct: float = 1.0
    daily_max_loss_r: float = 3.0
    max_open_trades: int = 3
    max_trades_per_day: int = 10      # 0 = no cap
    max_leverage: float = 1.0         # position value <= capital x this
    lot_size: int = 65                # options (NIFTY) are sized in whole lots
    brokerage_per_order: float = 20.0
    slippage_pct: float = 0.05        # per side, as % of the entry price
    one_per_symbol: bool = True       # no second open trade in a symbol that is already held
    cooldown_minutes: int = 30        # pause on a symbol after it stops out (0 = off)
    max_orders_per_hour: int = 6      # order-frequency limit (0 = off)
    committee_min_score: float = 0.0  # reject signals the analyst committee scores below this (0 = advisory only)
    vix_high: float = 20.0

    @classmethod
    def from_config(cls, cfg) -> "RiskLimits":
        return cls(
            capital=cfg.RISK_CAPITAL, risk_pct=cfg.RISK_PER_TRADE_PCT, daily_max_loss_r=cfg.DAILY_MAX_LOSS_R,
            max_open_trades=cfg.MAX_OPEN_TRADES, max_trades_per_day=cfg.PAPER_MAX_TRADES_DAY,
            max_leverage=cfg.PAPER_MAX_LEVERAGE, lot_size=cfg.PAPER_LOT_SIZE,
            brokerage_per_order=cfg.PAPER_BROKERAGE, slippage_pct=cfg.PAPER_SLIPPAGE_PCT,
            one_per_symbol=cfg.PAPER_ONE_PER_SYMBOL, cooldown_minutes=cfg.PAPER_COOLDOWN_MIN,
            max_orders_per_hour=cfg.PAPER_MAX_ORDERS_HOUR, committee_min_score=cfg.PAPER_COMMITTEE_MIN_SCORE,
            vix_high=cfg.REGIME_VIX_HIGH,
        )

    @property
    def risk_budget(self) -> float:
        return self.capital * self.risk_pct / 100.0

    @property
    def daily_loss_limit(self) -> float:
        return self.daily_max_loss_r * self.risk_budget


def position_size(limits: RiskLimits, entry: float, stop: float, side: str,
                  lot: int = 1) -> Tuple[int, float, str]:
    """(quantity, rupee risk at the stop, reason when quantity is 0). Quantity is a whole number of lots."""
    per_unit = risk_per_unit(side, entry, stop)
    if per_unit is None:
        return 0, 0.0, "no valid stop-loss on the signal"
    lot = max(1, lot)
    lots_by_risk = math.floor(limits.risk_budget / (per_unit * lot))
    if lots_by_risk < 1:
        return 0, 0.0, (f"stop too wide: risk per lot ₹{per_unit * lot:,.0f} exceeds the "
                        f"₹{limits.risk_budget:,.0f} per-trade budget")
    lots_by_capital = math.floor(limits.capital * limits.max_leverage / (entry * lot))
    if lots_by_capital < 1:
        return 0, 0.0, "position value exceeds capital x leverage"
    qty = min(lots_by_risk, lots_by_capital) * lot
    return qty, round(qty * per_unit, 2), ""


class PaperTrader:
    def __init__(self, store: SignalStore, limits: RiskLimits, db_path: Optional[str] = None,
                 context_fn: Optional[Callable[[], Optional[dict]]] = None):
        self.store = store
        self.limits = limits
        self.context_fn = context_fn or (lambda: None)
        path = db_path or store.path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(_SCHEMA)
            have = {r["name"] for r in self._db.execute("PRAGMA table_info(paper_trades)")}
            for name, kind in _COMMITTEE_COLUMNS:
                if name not in have:
                    self._db.execute(f"ALTER TABLE paper_trades ADD COLUMN {name} {kind}")
            self._db.commit()

    # ── Sync ──────────────────────────────────────────────────────────────────

    def sync(self, now: Optional[datetime] = None) -> dict:
        """Open trades for today's new signals and close those whose signal has resolved."""
        now = now or datetime.now(IST)
        with self._lock:
            opened, rejected = self._open_new(now.date().isoformat(), now)
            closed = self._close_resolved()
        if opened or rejected or closed:
            logger.info("Paper trades: %d opened, %d rejected, %d closed", opened, rejected, closed)
        return {"opened": opened, "rejected": rejected, "closed": closed}

    def _open_new(self, today: str, now: datetime) -> Tuple[int, int]:
        known = {r["signal_id"] for r in self._db.execute("SELECT signal_id FROM paper_trades WHERE day=?", (today,))}
        signals = self.store.query(start=today, end=today, kind="ENTRY", limit=5000)
        opened = rejected = 0
        context = self.context_fn()
        for sig in sorted(signals, key=lambda s: s.get("time") or ""):
            if sig["id"] in known:
                continue
            reason, qty, risk, review = self._admit(sig, today, context)
            if reason:
                self._insert(sig, today, now, 0, 0.0, "REJECTED", reason, review)
                rejected += 1
            else:
                self._insert(sig, today, now, qty, risk, "OPEN", None, review)
                opened += 1
        return opened, rejected

    def _recent_rs(self, source: Optional[str]) -> List[float]:
        rows = self.store.query(source=source, status="CLOSED", kind="ENTRY", limit=30)
        return [r["r_multiple"] for r in rows if r.get("r_multiple") is not None]

    def _admit(self, sig: dict, today: str, context: Optional[dict]) -> Tuple[str, int, float, dict]:
        lim = self.limits
        review = committee.debate(sig, context, self._recent_rs(sig.get("source")), lim.vix_high)
        lot = lim.lot_size if sig.get("source") in FNO_SOURCES else 1
        qty, risk, reason = position_size(lim, sig.get("entry") or 0, sig.get("stop_loss") or 0,
                                          sig.get("side") or "BUY", lot)
        if reason:
            return reason, 0, 0.0, review
        reason = self._rule_violation(sig, today, risk, review)
        return reason, (0 if reason else qty), (0.0 if reason else risk), review

    def _rule_violation(self, sig: dict, today: str, risk: float, review: dict) -> str:
        lim = self.limits
        symbol, at = sig.get("symbol"), _parse(sig.get("time"))
        open_n, open_risk = self._db.execute(
            "SELECT COUNT(*), COALESCE(SUM(risk_inr),0) FROM paper_trades WHERE status='OPEN'").fetchone()
        taken, realized = self._db.execute(
            "SELECT COUNT(*), COALESCE(SUM(net_pnl),0) FROM paper_trades WHERE day=? AND status!='REJECTED'",
            (today,)).fetchone()
        if lim.one_per_symbol and self._db.execute(
                "SELECT 1 FROM paper_trades WHERE status='OPEN' AND symbol=?", (symbol,)).fetchone():
            return f"already holding {symbol}"
        if lim.cooldown_minutes and at is not None:
            last = self._db.execute(
                "SELECT closed_at FROM paper_trades WHERE symbol=? AND outcome='STOP' AND closed_at IS NOT NULL"
                " ORDER BY closed_at DESC LIMIT 1", (symbol,)).fetchone()
            stopped = _parse(last["closed_at"]) if last else None
            if stopped is not None and 0 <= (at - stopped).total_seconds() < lim.cooldown_minutes * 60:
                return f"{symbol} stopped out less than {lim.cooldown_minutes} min ago (cooldown)"
        if lim.max_orders_per_hour and at is not None:
            recent = [r["opened_at"] for r in self._db.execute(
                "SELECT opened_at FROM paper_trades WHERE day=? AND status!='REJECTED'", (today,))]
            if sum(1 for t in recent if (_parse(t) is not None and 0 <= (at - _parse(t)).total_seconds() < 3600)) \
                    >= lim.max_orders_per_hour:
                return f"order-frequency limit ({lim.max_orders_per_hour}/hour) reached"
        if open_n >= lim.max_open_trades:
            return f"max open trades ({lim.max_open_trades}) reached"
        if lim.max_trades_per_day and taken >= lim.max_trades_per_day:
            return f"max trades per day ({lim.max_trades_per_day}) reached"
        loss_used = -min(realized, 0.0) + open_risk
        if loss_used + risk > lim.daily_loss_limit:
            return (f"daily loss limit: ₹{loss_used:,.0f} already lost or at risk + ₹{risk:,.0f} new "
                    f"> ₹{lim.daily_loss_limit:,.0f}")
        if lim.committee_min_score and review["score"] < lim.committee_min_score:
            return f"committee {review['verdict']} ({review['score']:.0f} < {lim.committee_min_score:.0f})"
        return ""

    def _insert(self, sig: dict, today: str, now: datetime, qty: int, risk: float, status: str,
                reason: Optional[str], review: dict) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO paper_trades (signal_id, day, opened_at, symbol, source, side, entry,"
            " stop_loss, target, qty, risk_inr, status, reject_reason, committee_score, committee_verdict,"
            " committee) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sig["id"], today, sig.get("time") or now.replace(tzinfo=None).isoformat(timespec="seconds"),
             sig.get("symbol"), sig.get("source"), sig.get("side"), sig.get("entry"), sig.get("stop_loss"),
             sig.get("target"), qty, risk, status, reason, review["score"], review["verdict"],
             json.dumps({k: review[k] for k in ("bull", "bear", "neutral")}, ensure_ascii=False)))
        self._db.commit()

    def _costs(self, entry: float, qty: int) -> float:
        slippage = 2 * entry * self.limits.slippage_pct / 100.0 * qty
        return round(2 * self.limits.brokerage_per_order + slippage, 2)

    def _close_resolved(self) -> int:
        closed = 0
        for t in self._db.execute("SELECT * FROM paper_trades WHERE status='OPEN'").fetchall():
            sig = self.store.get(t["signal_id"])
            if sig is None or sig.get("status") != "CLOSED":
                continue
            gross = round((sig.get("pnl_pts") or 0.0) * t["qty"], 2)
            costs = self._costs(t["entry"] or 0.0, t["qty"])
            self._db.execute(
                "UPDATE paper_trades SET status='CLOSED', outcome=?, exit_price=?, closed_at=?, gross_pnl=?,"
                " costs=?, net_pnl=? WHERE id=?",
                (sig.get("outcome"), sig.get("exit_price"), sig.get("exit_time"), gross, costs,
                 round(gross - costs, 2), t["id"]))
            closed += 1
        if closed:
            self._db.commit()
        return closed

    # ── Reads ─────────────────────────────────────────────────────────────────

    def trades(self, limit: int = 200, day: Optional[str] = None) -> List[dict]:
        sql, args = "SELECT * FROM paper_trades", []
        if day:
            sql += " WHERE day=?"
            args.append(day)
        sql += " ORDER BY opened_at DESC, id DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = [dict(r) for r in self._db.execute(sql, args).fetchall()]
        for row in rows:
            row["committee"] = json.loads(row["committee"]) if row.get("committee") else None
        return rows

    def summary(self, today: Optional[str] = None) -> dict:
        lim = self.limits
        today = today or datetime.now(IST).date().isoformat()
        with self._lock:
            closed = self._db.execute(
                "SELECT COUNT(*), COALESCE(SUM(net_pnl),0), COALESCE(SUM(costs),0),"
                " COALESCE(SUM(net_pnl>0),0), COALESCE(SUM(net_pnl<0),0) FROM paper_trades WHERE status='CLOSED'"
            ).fetchone()
            open_n, open_risk = self._db.execute(
                "SELECT COUNT(*), COALESCE(SUM(risk_inr),0) FROM paper_trades WHERE status='OPEN'").fetchone()
            day_pnl, day_taken = self._db.execute(
                "SELECT COALESCE(SUM(net_pnl),0), COUNT(*) FROM paper_trades WHERE day=? AND status!='REJECTED'",
                (today,)).fetchone()
            day_rejected = self._db.execute(
                "SELECT COUNT(*) FROM paper_trades WHERE day=? AND status='REJECTED'", (today,)).fetchone()[0]
            daily = [r[0] for r in self._db.execute(
                "SELECT SUM(net_pnl) FROM paper_trades WHERE status='CLOSED' GROUP BY day ORDER BY day")]
        n, net, costs, wins, losses = closed
        loss_used = -min(day_pnl, 0.0) + open_risk
        return {
            "capital": lim.capital, "equity": round(lim.capital + net, 2),
            "risk_metrics": risk_metrics.from_daily_pnl(daily, lim.capital),
            "closed": n, "net_pnl": round(net, 2), "costs": round(costs, 2),
            "win_rate": round(100.0 * wins / (wins + losses), 1) if wins + losses else None,
            "open": open_n, "open_risk": round(open_risk, 2),
            "today": {"day": today, "trades": day_taken, "rejected": day_rejected, "net_pnl": round(day_pnl, 2),
                      "loss_limit": round(lim.daily_loss_limit, 2),
                      "loss_left": round(max(lim.daily_loss_limit - loss_used, 0.0), 2),
                      "halt": loss_used >= lim.daily_loss_limit},
            "limits": {"risk_per_trade": round(lim.risk_budget, 2), "max_open_trades": lim.max_open_trades,
                       "max_trades_per_day": lim.max_trades_per_day},
        }
