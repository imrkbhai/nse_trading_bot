"""
NIFTY FNO Options Signal Engine
================================
Faithful Python port of the TradingView Pine Script "NIFTY CE & PE Separated".

Signal Logic:
  BUY CE : ce_close > ce_vwap AND ce_close > ce_ema20
           AND spot_close > spot_vwap AND spot_close > spot_ema20
  BUY PE : pe_close > pe_vwap  AND  spot_close < spot_vwap
  CE POC / PE POC = midpoint (high + low) / 2 of that option's first 5-min candle.

Trade Rules:
  - One directional trade at a time; after exit, the next fresh entry signal can trade
  - SL on the option premium: entry - FNO_SL_PTS (20)
  - T1 hit  → book FNO_T1_BOOK_PCT (50%); keep the original SL
  - T2 hit  → exit the rest

Session values (ORB / POC / VWAP) are recomputed from scratch on every
call so there is no cumulative drift.  Only trade-state (entries, exits,
T1/T2 flags) is persisted across calls.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import pytz

from fno.smc_context import summarize_smc_context

logger = logging.getLogger(__name__)
IST = pytz.timezone("Asia/Kolkata")


# ── Signal dataclass ──────────────────────────────────────────────────────────

@dataclass
class OptionsSignal:
    time:          str
    signal_type:   str    # BUY_CE | BUY_PE | CE_T1 | CE_T2 | CE_SL | PE_T1 | PE_T2 | PE_SL | STRADDLE_SL
    ce_symbol:     str
    pe_symbol:     str
    ce_price:      float
    pe_price:      float
    spot_price:    float
    poc:           float  # POC of the signal's own side (CE POC or PE POC)
    ce_vwap:       float
    pe_vwap:       float
    spot_vwap:     float
    spot_orb_high: float
    spot_orb_low:  float
    ce_entry:      float = 0.0
    pe_entry:      float = 0.0
    ce_target1:    float = 0.0
    ce_target2:    float = 0.0
    pe_target1:    float = 0.0
    pe_target2:    float = 0.0
    reasons:       List[str] = field(default_factory=list)
    confidence:    float = 90.0   # entries: entry_confidence(); exits keep this default
    ce_poc:        float = 0.0
    pe_poc:        float = 0.0
    sl_price:      float = 0.0   # premium SL of the signal's side after this event
    exit_price:    float = 0.0   # premium the remaining quantity exited at (T2 / SL)
    pnl_pts:       float = 0.0   # per-unit P&L incl. the part booked at T1
    booked_pct:    float = 0.0   # % of quantity booked at T1


# ── Entry confidence ──────────────────────────────────────────────────────────

CONF_BASE = 50.0


def _part(value: float, full_at: float, points: float) -> float:
    """0 at value <= 0, `points` at value >= full_at, linear in between."""
    return points * min(max(value / full_at, 0.0), 1.0)


def entry_confidence(prem: float, prem_vwap: float, spot: float, spot_vwap: float,
                     spot_atr: float) -> Tuple[float, str]:
    """Entry quality 50-100 with a one-line breakdown.

    Scores fresh NIFTY moves near VWAP and option premiums that are not stretched above VWAP.
    POC is informational and does not affect entry qualification or confidence.
    """
    vwap_pct = (prem / prem_vwap - 1) * 100 if prem_vwap > 0 else 0.0
    spot_atrs = abs(spot - spot_vwap) / spot_atr if spot_atr > 0 else 1.0
    fresh_pts = _part(1.0 - spot_atrs, 0.75, 25.0)            # full within 0.25 ATR of VWAP, 0 at 1 ATR
    calm_pts = _part(10.0 - vwap_pct, 5.0, 25.0)              # full up to 5 % over VWAP, 0 at 10 %
    score = round(CONF_BASE + fresh_pts + calm_pts, 1)
    why = (f"Confidence {score:.0f} = base {CONF_BASE:.0f} + NIFTY {spot_atrs:.2f} ATR from VWAP {fresh_pts:.0f}"
           f" + prem {vwap_pct:.1f}% over VWAP {calm_pts:.0f}")
    return score, why


# ── Engine ────────────────────────────────────────────────────────────────────

class OptionsEngine:
    """
    Stateful options engine.  Call ``update(ce_df, pe_df, spot_df)``
    every 5 minutes with the latest OHLCV data for the current session.
    """

    def __init__(self, config):
        self.config = config
        self._session_date: Optional[date] = None
        self.ce_symbol: str = getattr(config, "FNO_CE_SYMBOL", "")
        self.pe_symbol: str = getattr(config, "FNO_PE_SYMBOL", "")
        self._snapshot: dict = {}   # latest live market values for the dashboard
        self._reset_trade_state()

    # ── Public API ────────────────────────────────────────────────────────────

    def warm_up(self, ce_df: pd.DataFrame, pe_df: pd.DataFrame, spot_df: pd.DataFrame,
                session_date: Optional[date] = None) -> None:
        """On the first call of a session, replay the session's earlier bars (signals discarded)
        so an engine started mid-day knows the trades already taken. Frames must be aligned."""
        day = session_date or datetime.now(IST).date()
        if day == self._session_date or ce_df is None or pe_df is None or spot_df is None:
            return
        first = len(ce_df) - len(self._today_bars(ce_df, day))
        for i in range(first + 2, len(ce_df)):
            self.update(ce_df.iloc[:i], pe_df.iloc[:i], spot_df.iloc[:i], session_date=day)

    def update(
        self,
        ce_df:   pd.DataFrame,
        pe_df:   pd.DataFrame,
        spot_df: pd.DataFrame,
        session_date: Optional[date] = None,
    ) -> List[OptionsSignal]:
        """
        Process the latest 5-minute candle and return any new signals.
        Returns empty list if conditions are not met or no new signal.
        ``session_date`` replays a past day; live calls use today (IST).
        """
        if ce_df is None or pe_df is None or spot_df is None:
            return []
        if len(ce_df) < 2 or len(pe_df) < 2 or len(spot_df) < 2:
            return []

        try:
            today_ist = session_date or datetime.now(IST).date()

            # Roll the session on the calendar day in IST, not on the last candle date.
            # This keeps the dashboard aligned with the new trading day even before the
            # first intraday candle arrives.
            if today_ist != self._session_date:
                self._session_date = today_ist
                self._reset_trade_state()
                logger.info(f"FNO: New session {today_ist}")

            # ── Filter to today's session bars ────────────────────────────
            ce_today   = self._today_bars(ce_df, today_ist)
            pe_today   = self._today_bars(pe_df, today_ist)
            spot_today = self._today_bars(spot_df, today_ist)

            if len(ce_today) == 0 or len(pe_today) == 0 or len(spot_today) == 0:
                return []

            # ── Compute session values (ORB, POC, VWAP) ──────────────────
            sv = self._compute_session_values(ce_today, pe_today, spot_today)
            if sv is None:
                return []
            sv["spot_smc_context"] = summarize_smc_context(spot_today)

            # ── Latest bar values ─────────────────────────────────────────
            ce_c    = float(ce_today["close"].iloc[-1])
            ce_h    = float(ce_today["high"].iloc[-1])
            ce_l    = float(ce_today["low"].iloc[-1])
            ce_o    = float(ce_today["open"].iloc[-1])
            pe_c    = float(pe_today["close"].iloc[-1])
            pe_h    = float(pe_today["high"].iloc[-1])
            pe_l    = float(pe_today["low"].iloc[-1])
            pe_o    = float(pe_today["open"].iloc[-1])
            spot_c  = float(spot_today["close"].iloc[-1])
            ts_ist  = self._to_ist(ce_today.index[-1])
            hh, mm  = ts_ist.hour, ts_ist.minute

            ce_atr  = self._atr(ce_today)
            pe_atr  = self._atr(pe_today)
            spot_atr = self._atr(spot_today)
            ce_ema20 = float(ce_today["close"].ewm(span=20, adjust=False).mean().iloc[-1])
            pe_ema20 = float(pe_today["close"].ewm(span=20, adjust=False).mean().iloc[-1])

            ce_poc      = sv["ce_poc"]
            pe_poc      = sv["pe_poc"]
            ce_vwap     = sv["ce_vwap"]
            pe_vwap     = sv["pe_vwap"]
            spot_vwap   = sv["spot_vwap"]
            spot_ema20  = sv["spot_ema20"]
            orb_hi      = sv["spot_orb_high"]
            orb_lo      = sv["spot_orb_low"]
            orb_mid     = sv["spot_orb_mid"]

            # ── Publish live snapshot for the dashboard ───────────────────
            self._snapshot = {
                "ce_price":      ce_c,
                "pe_price":      pe_c,
                "spot_price":    spot_c,
                "ce_poc":        ce_poc,
                "pe_poc":        pe_poc,
                "ce_vwap":       ce_vwap,
                "pe_vwap":       pe_vwap,
                "spot_vwap":     spot_vwap,
                "spot_ema20":    spot_ema20,
                "spot_smc_context": sv["spot_smc_context"],
                "spot_orb_high": orb_hi,
                "spot_orb_low":  orb_lo,
                "spot_orb_mid":  orb_mid,
            }

            signals: List[OptionsSignal] = []

            # ── Straddle entry ────────────────────────────────────────────
            se_h = getattr(self.config, "FNO_STRADDLE_ENTRY_HOUR", 9)
            se_m = getattr(self.config, "FNO_STRADDLE_ENTRY_MIN",  20)
            if hh == se_h and mm == se_m and self._straddle_entry is None:
                self._straddle_entry = ce_c + pe_c
                sl_pct = getattr(self.config, "FNO_STRADDLE_SL_PCT", 15.0)
                self._straddle_sl = self._straddle_entry * (1 + sl_pct / 100.0)
                logger.info(f"Straddle entry={self._straddle_entry:.0f} SL={self._straddle_sl:.0f}")

            straddle_c = ce_c + pe_c
            straddle_sl_cross = (self._straddle_sl is not None and
                                  straddle_c > self._straddle_sl)

            # ── No-trade time windows ─────────────────────────────────────
            # Block new entries: before 9:20 (opening spike) and after 14:30
            # (theta decay zone — last 60 min premiums collapse fast)
            no_new_entry = (
                (hh == 9  and mm < 20) or    # pre-open / first candle noise
                (hh == 14 and mm >= 30) or   # theta-decay zone
                hh >= 15                     # closing session
            )
            if no_new_entry and (hh != 9 or mm >= 20):  # only log once per window
                pass  # exits still processed — only entries blocked

            # ── Signal conditions ─────────────────────────────────────────
            long_ce = (ce_c > ce_vwap and ce_c > ce_ema20 and
                       spot_c > spot_vwap and spot_c > spot_ema20)
            long_pe = (pe_c > pe_vwap and pe_c > pe_ema20 and
                       spot_c < spot_vwap and spot_c < spot_ema20)
            # FNO_ENTRY_MODE: cross = setup must newly form; pending = once per setup, even if it formed
            # while the other side was open; hold = any candle the setup holds, after that side's last exit
            mode = str(getattr(self.config, "FNO_ENTRY_MODE", "hold")).lower()
            if not long_ce:
                self._ce_setup_used = False
            if not long_pe:
                self._pe_setup_used = False

            # ── Exit checks (before entry); SL first so a bar touching both counts as a loss ──
            # The entry bar itself is skipped: its range may predate the entry at its close.
            if self._in_ce_trade and ts_ist != self._ce_entry_ts:
                signals.extend(self._manage_exit("ce", ce_o, ce_h, ce_l, ts_ist, ce_c, pe_c, spot_c, sv))
            if self._in_pe_trade and ts_ist != self._pe_entry_ts:
                signals.extend(self._manage_exit("pe", pe_o, pe_h, pe_l, ts_ist, ce_c, pe_c, spot_c, sv))

            # After exits, so a side never re-enters on the candle it just exited on.
            ce_ready = {"cross": not self._prev_long_ce, "pending": not self._ce_setup_used}.get(mode, ts_ist != self._ce_exit_ts)
            pe_ready = {"cross": not self._prev_long_pe, "pending": not self._pe_setup_used}.get(mode, ts_ist != self._pe_exit_ts)
            max_trades = int(getattr(self.config, "FNO_MAX_TRADES_DAY", 2))
            if max_trades and self._entries_today >= max_trades:
                ce_ready = pe_ready = False

            # ── CE entry ──────────────────────────────────────────────────
            ce_trigger = (long_ce and ce_ready and
                          not self._in_ce_trade and not self._ce_done and
                          not self._in_pe_trade and
                          not no_new_entry)   # respect no-trade window
            if ce_trigger:
                t1, t2 = self._targets(ce_c, ce_atr)
                sl = self._initial_sl(ce_c)
                self._in_ce_trade  = True
                self._ce_done      = True
                self._ce_setup_used = True
                self._entries_today += 1
                self._ce_entry     = ce_c
                self._ce_entry_ts  = ts_ist
                self._ce_t1        = t1
                self._ce_t2        = t2
                self._ce_t1_done   = False
                self._ce_sl        = sl
                reasons = [
                    f"CE ({ce_c:.0f}) > CE VWAP ({ce_vwap:.0f})",
                    f"CE ({ce_c:.0f}) > CE EMA 20 ({ce_ema20:.0f})",
                    f"Spot ({spot_c:.0f}) > Spot VWAP ({spot_vwap:.0f})",
                    f"Spot ({spot_c:.0f}) > Spot EMA 20 ({spot_ema20:.0f})",
                    f"NIFTY SMC context: {sv['spot_smc_context']}",
                ]
                conf, why = entry_confidence(ce_c, ce_vwap, spot_c, spot_vwap, spot_atr)
                s = self._sig("BUY_CE", ts_ist, ce_c, pe_c, spot_c, sv, reasons + [why])
                s.confidence = conf
                s.ce_entry   = ce_c
                s.ce_target1 = t1
                s.ce_target2 = t2
                s.sl_price   = sl
                signals.append(s)
                logger.info(f"BUY CE | entry={ce_c:.0f} T1={t1:.0f} T2={t2:.0f} SL={sl:.2f}")

            # ── PE entry ──────────────────────────────────────────────────
            pe_trigger = (long_pe and pe_ready and
                          not self._in_pe_trade and not self._pe_done and
                          not self._in_ce_trade and
                          not no_new_entry)   # respect no-trade window
            if pe_trigger:
                t1, t2 = self._targets(pe_c, pe_atr)
                sl = self._initial_sl(pe_c)
                self._in_pe_trade  = True
                self._pe_done      = True
                self._pe_setup_used = True
                self._entries_today += 1
                self._pe_entry     = pe_c
                self._pe_entry_ts  = ts_ist
                self._pe_t1        = t1
                self._pe_t2        = t2
                self._pe_t1_done   = False
                self._pe_sl        = sl
                reasons = [
                    f"PE ({pe_c:.0f}) > PE VWAP ({pe_vwap:.0f})",
                    f"PE ({pe_c:.0f}) > PE EMA 20 ({pe_ema20:.0f})",
                    f"Spot ({spot_c:.0f}) < Spot VWAP ({spot_vwap:.0f})",
                    f"Spot ({spot_c:.0f}) < Spot EMA 20 ({spot_ema20:.0f})",
                    f"NIFTY SMC context: {sv['spot_smc_context']}",
                ]
                conf, why = entry_confidence(pe_c, pe_vwap, spot_c, spot_vwap, spot_atr)
                s = self._sig("BUY_PE", ts_ist, ce_c, pe_c, spot_c, sv, reasons + [why])
                s.confidence = conf
                s.pe_entry   = pe_c
                s.pe_target1 = t1
                s.pe_target2 = t2
                s.sl_price   = sl
                signals.append(s)
                logger.info(f"BUY PE | entry={pe_c:.0f} T1={t1:.0f} T2={t2:.0f} SL={sl:.2f}")

            # ── Straddle SL ───────────────────────────────────────────────
            if straddle_sl_cross:
                pnl = ((self._straddle_entry - straddle_c) / self._straddle_entry * 100
                       if self._straddle_entry else 0)
                signals.append(self._sig(
                    "STRADDLE_SL", ts_ist, ce_c, pe_c, spot_c, sv,
                    [f"Straddle SL hit | val={straddle_c:.0f} SL={self._straddle_sl:.0f}",
                     f"P&L: {pnl:.1f}%"]
                ))

            # ── Update previous-bar flags ─────────────────────────────────
            self._prev_long_ce = long_ce
            self._prev_long_pe = long_pe

            return signals

        except Exception as exc:
            logger.error(f"OptionsEngine.update: {exc}", exc_info=True)
            return []

    def get_status(self) -> dict:
        """Return engine state snapshot (used by dashboard /api/fno/status)."""
        session_date = self._session_date or datetime.now(IST).date()
        return {
            "session":       str(session_date),
            "ce_symbol":     self.ce_symbol,
            "pe_symbol":     self.pe_symbol,
            "in_ce_trade":   self._in_ce_trade,
            "ce_entry":      self._ce_entry,
            "ce_target1":    self._ce_t1,
            "ce_target2":    self._ce_t2,
            "ce_t1_done":    self._ce_t1_done,
            "ce_sl":         self._ce_sl,
            "in_pe_trade":   self._in_pe_trade,
            "pe_entry":      self._pe_entry,
            "pe_target1":    self._pe_t1,
            "pe_target2":    self._pe_t2,
            "pe_t1_done":    self._pe_t1_done,
            "pe_sl":         self._pe_sl,
            "straddle_entry": self._straddle_entry,
            "straddle_sl":    self._straddle_sl,
            "t1_book_pct":    self._book_pct(),
            # live market snapshot (populates the dashboard's price cards
            # and key-level pills even when no new signal has fired)
            **self._snapshot,
        }

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _reset_trade_state(self):
        """Reset all trade + straddle state (called on new session)."""
        self._in_ce_trade = False
        self._ce_entry:    Optional[float] = None
        self._ce_entry_ts: Optional[datetime] = None
        self._ce_t1:       Optional[float] = None
        self._ce_t2:       Optional[float] = None
        self._ce_t1_done   = False
        self._ce_sl:       Optional[float] = None
        self._ce_done      = False

        self._in_pe_trade  = False
        self._pe_entry:    Optional[float] = None
        self._pe_entry_ts: Optional[datetime] = None
        self._pe_t1:       Optional[float] = None
        self._pe_t2:       Optional[float] = None
        self._pe_t1_done   = False
        self._pe_sl:       Optional[float] = None
        self._pe_done      = False

        self._prev_long_ce = False
        self._prev_long_pe = False
        self._ce_exit_ts: Optional[datetime] = None
        self._pe_exit_ts: Optional[datetime] = None
        self._ce_setup_used = False
        self._pe_setup_used = False
        self._entries_today = 0

        self._straddle_entry: Optional[float] = None
        self._straddle_sl:    Optional[float] = None

    def _reset_ce_trade(self):
        self._in_ce_trade = False
        self._ce_entry    = None
        self._ce_entry_ts = None
        self._ce_t1       = None
        self._ce_t2       = None
        self._ce_t1_done  = False
        self._ce_sl       = None

    def _reset_pe_trade(self):
        self._in_pe_trade = False
        self._pe_entry    = None
        self._pe_entry_ts = None
        self._pe_t1       = None
        self._pe_t2       = None
        self._pe_t1_done  = False
        self._pe_sl       = None

    def _book_pct(self) -> float:
        return float(getattr(self.config, "FNO_T1_BOOK_PCT", 50.0))

    def _initial_sl(self, entry: float) -> float:
        return round(entry - float(getattr(self.config, "FNO_SL_PTS", 20.0)), 2)

    def _manage_exit(self, k: str, o: float, h: float, l: float, ts_ist: datetime,
                     ce_c: float, pe_c: float, spot_c: float, sv: dict) -> List[OptionsSignal]:
        """SL / T1 / T2 handling for side ``k`` ("ce" or "pe") on the latest bar."""
        side = k.upper()
        entry, sl = getattr(self, f"_{k}_entry"), getattr(self, f"_{k}_sl")
        t1, t2 = getattr(self, f"_{k}_t1"), getattr(self, f"_{k}_t2")
        t1_done = getattr(self, f"_{k}_t1_done")
        booked = self._book_pct() / 100.0 if t1_done else 0.0

        def close_trade(kind: str, exit_px: float, reason: str) -> OptionsSignal:
            s = self._sig(f"{side}_{kind}", ts_ist, ce_c, pe_c, spot_c, sv, [reason])
            s.exit_price = round(exit_px, 2)
            s.pnl_pts = round(booked * (t1 - entry) + (1 - booked) * (exit_px - entry), 2)
            s.booked_pct = booked * 100
            s.sl_price = sl
            getattr(self, f"_reset_{k}_trade")()
            setattr(self, f"_{k}_done", False)   # re-arm: the side can trade again
            setattr(self, f"_{k}_exit_ts", ts_ist)   # re-entry needs a later candle
            logger.info(f"{side} {kind} | exit={exit_px:.2f} pnl={s.pnl_pts:+.2f}")
            return s

        if l <= sl:
            exit_px = min(o, sl)   # a gap through the stop fills at the open
            return [close_trade("SL", exit_px, f"{side} SL | prem {l:.0f} ≤ {sl:.2f}")]

        out: List[OptionsSignal] = []
        if not t1_done and h >= t1:
            setattr(self, f"_{k}_t1_done", True)
            booked = self._book_pct() / 100.0
            s = self._sig(f"{side}_T1", ts_ist, ce_c, pe_c, spot_c, sv,
                          [f"{side} T1 hit | book {self._book_pct():.0f}% at {t1:.2f}",
                           f"Original SL remains {sl:.2f}"])
            s.sl_price = sl
            s.booked_pct = booked * 100
            s.pnl_pts = round(booked * (t1 - entry), 2)
            out.append(s)
            sl = entry
        if h >= t2:
            out.append(close_trade("T2", t2, f"{side} T2 hit | prem {h:.0f} ≥ {t2:.2f}"))
        return out

    @staticmethod
    def _to_ist(ts) -> datetime:
        if ts.tzinfo is None:
            return ts.tz_localize("UTC").tz_convert(IST)
        return ts.tz_convert(IST)

    def _today_bars(self, df: pd.DataFrame, day: date) -> pd.DataFrame:
        """Return the session day's (IST) bars only."""
        ist_idx = (df.index.tz_localize("UTC", nonexistent="NaT")
                   if df.index.tzinfo is None else df.index).tz_convert(IST)
        return df[ist_idx.date == day]

    @staticmethod
    def _compute_session_values(
        ce:   pd.DataFrame,
        pe:   pd.DataFrame,
        spot: pd.DataFrame,
    ) -> Optional[dict]:
        """Compute ORB, POC, VWAP, and spot EMA 20 from today's bars."""
        try:
            def vwap_series(d: pd.DataFrame) -> float:
                tp  = (d["high"] + d["low"] + d["close"]) / 3.0
                vol = d["volume"].clip(lower=0)
                cv  = vol.cumsum()
                return float((tp * vol).cumsum().iloc[-1] / cv.iloc[-1]) if cv.iloc[-1] > 0 else float(d["close"].iloc[-1])

            # First bar = Opening Range
            orb_ce_h   = float(ce["high"].iloc[0])
            orb_ce_l   = float(ce["low"].iloc[0])
            orb_pe_h   = float(pe["high"].iloc[0])
            orb_pe_l   = float(pe["low"].iloc[0])
            orb_spot_h = float(spot["high"].iloc[0])
            orb_spot_l = float(spot["low"].iloc[0])

            # Each side's POC = midpoint of its own first-bar range
            return {
                "ce_poc":       (orb_ce_h + orb_ce_l) / 2.0,
                "pe_poc":       (orb_pe_h + orb_pe_l) / 2.0,
                "ce_vwap":      vwap_series(ce),
                "pe_vwap":      vwap_series(pe),
                "spot_vwap":    vwap_series(spot),
                "spot_ema20":   float(spot["close"].ewm(span=20, adjust=False).mean().iloc[-1]),
                "spot_orb_high": orb_spot_h,
                "spot_orb_low":  orb_spot_l,
                "spot_orb_mid":  (orb_spot_h + orb_spot_l) / 2.0,
            }
        except Exception as exc:
            logger.debug(f"_compute_session_values: {exc}")
            return None

    def _targets(self, entry: float, atr: float) -> Tuple[float, float]:
        cfg = self.config
        ttype = getattr(cfg, "FNO_TARGET_TYPE", "Points")
        if ttype == "Percentage":
            t1 = entry * (1 + getattr(cfg, "FNO_TARGET1_PCT", 50.0) / 100.0)
            t2 = entry * (1 + getattr(cfg, "FNO_TARGET2_PCT", 100.0) / 100.0)
        elif ttype == "ATR":
            t1 = entry + atr * getattr(cfg, "FNO_ATR_MULT_T1", 1.0)
            t2 = entry + atr * getattr(cfg, "FNO_ATR_MULT_T2", 2.0)
        else:  # Points (default)
            t1 = entry + getattr(cfg, "FNO_TARGET1_PTS", 30.0)
            t2 = entry + getattr(cfg, "FNO_TARGET2_PTS", 50.0)
        return round(t1, 2), round(t2, 2)

    @staticmethod
    def _atr(df: pd.DataFrame, period: int = 14) -> float:
        if len(df) < 2:
            return float(df["high"].iloc[-1] - df["low"].iloc[-1])
        h = df["high"].values[-period - 1:]
        l = df["low"].values[-period - 1:]
        c = df["close"].values[-period - 1:]
        pc = np.roll(c, 1); pc[0] = c[0]
        tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
        return float(tr[-min(period, len(tr)):].mean())

    def _sig(
        self,
        signal_type: str,
        ts_ist:      datetime,
        ce_c: float, pe_c: float, spot_c: float,
        sv:   dict,
        reasons: List[str],
    ) -> OptionsSignal:
        return OptionsSignal(
            time          = ts_ist.strftime("%Y-%m-%d %H:%M"),
            signal_type   = signal_type,
            ce_symbol     = self.ce_symbol or getattr(self.config, "FNO_CE_SYMBOL", "CE"),
            pe_symbol     = self.pe_symbol or getattr(self.config, "FNO_PE_SYMBOL", "PE"),
            ce_price      = round(ce_c, 2),
            pe_price      = round(pe_c, 2),
            spot_price    = round(spot_c, 2),
            poc           = round(sv["pe_poc"] if "PE" in signal_type else sv["ce_poc"], 2),
            ce_poc        = round(sv["ce_poc"], 2),
            pe_poc        = round(sv["pe_poc"], 2),
            ce_vwap       = round(sv["ce_vwap"], 2),
            pe_vwap       = round(sv["pe_vwap"], 2),
            spot_vwap     = round(sv["spot_vwap"], 2),
            spot_orb_high = round(sv["spot_orb_high"], 2),
            spot_orb_low  = round(sv["spot_orb_low"], 2),
            reasons       = reasons,
        )
