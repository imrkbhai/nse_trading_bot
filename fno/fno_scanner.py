"""FNO Options Scanner — fetches CE / PE / Spot data and runs OptionsEngine."""
from __future__ import annotations

import logging
from datetime import datetime, date, timedelta
from typing import Optional, Tuple

from config import Config
from data.fyers_client import FyersClient
from fno.contracts import parse_expiries, select_contracts
from fno.options_engine import OptionsEngine, OptionsSignal
from fno.replay import _call, day_candles
from shared_state import state

logger = logging.getLogger(__name__)


class FNOScanner:
    def __init__(self, config: Config):
        self.config = config
        self.client = FyersClient(config.FYERS_CLIENT_ID, config.FYERS_ACCESS_TOKEN)
        self.engine = OptionsEngine(config)
        self._last_ce_sym: str = ""
        self._last_pe_sym: str = ""
        # Lock symbols once confirmed, hold for entire session day
        self._locked_date: Optional[date] = None
        self._locked_ce: str = ""
        self._locked_pe: str = ""

    # ── ATM symbol auto-detection ─────────────────────────────────────────────

    def detect_atm_symbols(self) -> Tuple[str, str]:
        """
        ATM CE/PE of the current expiry, taken from Fyers' option-chain expiry list
        (NSE moves expiries around holidays). On expiry day: next expiry's
        ATM+100 CE / ATM-100 PE. Falls back to config values if Fyers fails.
        """
        today = datetime.now().date()

        # Return locked symbols if already confirmed for today
        if self._locked_date == today and self._locked_ce and self._locked_pe:
            logger.debug(f"Using locked symbols: CE={self._locked_ce}  PE={self._locked_pe}")
            return self._locked_ce, self._locked_pe

        spot_sym = getattr(self.config, "FNO_SPOT_SYMBOL", "NSE:NIFTY50-INDEX")
        try:
            r = _call(self.client.fyers.optionchain,
                      {"symbol": spot_sym, "strikecount": 1, "timestamp": ""})
            if r.get("s") != "ok":
                raise ValueError(r.get("message", "optionchain error"))
            data = r.get("data", {})
            # The 09:15 candle's close sets the day's ATM (as the replay does), so a restart keeps the contracts.
            first = day_candles(self.client.fyers, spot_sym, today)
            spot = next((o for o in data.get("optionsChain", []) if o.get("strike_price") == -1), None)
            spot_px = float(first["close"].iloc[0]) if first is not None and len(first) else float((spot or {}).get("ltp") or 0)
            if not spot_px:
                raise ValueError("spot price missing from option chain")

            c = select_contracts(parse_expiries(data), today, spot_px)
            logger.info(
                f"{'EXPIRY DAY → next expiry' if c.expiry_day else 'ATM'} {c.expiry}: "
                f"Spot={spot_px:.0f} ATM={c.atm} CE={c.ce}  PE={c.pe}"
            )
            self._last_ce_sym = c.ce
            self._last_pe_sym = c.pe
            return c.ce, c.pe
        except Exception as exc:
            logger.warning(f"detect_atm_symbols failed: {exc}")

        # Fall back to config / last known
        fb_ce = self._last_ce_sym or getattr(self.config, "FNO_CE_SYMBOL", "")
        fb_pe = self._last_pe_sym or getattr(self.config, "FNO_PE_SYMBOL", "")
        logger.info(f"ATM fallback: CE={fb_ce}  PE={fb_pe}")
        return fb_ce, fb_pe

    # ── Public ────────────────────────────────────────────────────────────────

    def run_cycle(self):
        """Fetch latest 5-min data for CE, PE, Spot and process signals."""
        state.set_running(True)
        try:
            # Always auto-detect ATM; config symbols used only as fallback
            ce_sym, pe_sym = self.detect_atm_symbols()
            spot_sym = getattr(self.config, "FNO_SPOT_SYMBOL", "NSE:NIFTY50-INDEX")

            if not ce_sym or not pe_sym:
                logger.warning("FNO scan: no ATM symbols found, skipping")
                return

            # Update engine with current symbols
            self.engine.ce_symbol = ce_sym
            self.engine.pe_symbol = pe_sym

            # Publish a live snapshot immediately so the dashboard reflects the
            # current IST session even if Fyers data is temporarily unavailable.
            state.fno_status = self.engine.get_status()

            logger.info(f"FNO scan | CE={ce_sym}  PE={pe_sym}")

            # Fetch 2 days to ensure we always have today's session
            ce_df   = self.client.get_ohlcv(ce_sym,   "5minute", days=2)
            pe_df   = self.client.get_ohlcv(pe_sym,   "5minute", days=2)
            spot_df = self.client.get_ohlcv(spot_sym, "5minute", days=2)

            if ce_df is None or pe_df is None or spot_df is None:
                logger.warning("FNO scan: missing data from Fyers")
                state.fno_status = self.engine.get_status()
                return

            # Data confirmed — lock symbols for the rest of today
            today = datetime.now().date()
            if self._locked_date != today:
                self._locked_date = today
                self._locked_ce   = ce_sym
                self._locked_pe   = pe_sym
                logger.info(f"Symbols locked for {today}: CE={ce_sym}  PE={pe_sym}")

            common = ce_df.index.intersection(pe_df.index).intersection(spot_df.index)
            ce_df, pe_df, spot_df = ce_df.loc[common], pe_df.loc[common], spot_df.loc[common]
            self.engine.warm_up(ce_df, pe_df, spot_df)   # no-op unless the engine is new for today
            signals = self.engine.update(ce_df, pe_df, spot_df)

            for sig in signals:
                state.add_signal(self._to_state_dict(sig))

            # Expose engine status for /api/fno/status
            state.fno_status = self.engine.get_status()
            state.update_scan_stats(3)   # 3 instruments scanned

        except Exception as exc:
            logger.error(f"FNO scan error: {exc}", exc_info=True)
        finally:
            state.set_running(False)

    # ── Helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    def _to_state_dict(sig: OptionsSignal) -> dict:
        """Convert OptionsSignal to the shared_state dict format."""
        is_buy = sig.signal_type in ("BUY_CE", "BUY_PE")
        is_ce  = "CE" in sig.signal_type

        return {
            "source":       "fno",
            "time":         sig.time,
            "symbol":       sig.ce_symbol if is_ce else sig.pe_symbol,
            "signal":       "BUY" if is_buy else sig.signal_type,
            "signal_type":  sig.signal_type,
            "ce_symbol":    sig.ce_symbol,
            "pe_symbol":    sig.pe_symbol,
            "price":        sig.ce_price if is_ce else sig.pe_price,
            "target":       sig.ce_target2 if is_ce else sig.pe_target2,
            "stop_loss":    sig.sl_price,
            "atr_value":    0.0,
            "rsi_value":    0.0,
            "volume_ratio": 0.0,
            "confidence":   sig.confidence,
            "reasons":      sig.reasons,
            "outcome":      "",
            # Extra FNO-specific fields (shown on dashboard if columns exist)
            "ce_price":     sig.ce_price,
            "pe_price":     sig.pe_price,
            "spot_price":   sig.spot_price,
            "poc":          sig.poc,
            "ce_poc":       sig.ce_poc,
            "pe_poc":       sig.pe_poc,
            "ce_vwap":      sig.ce_vwap,
            "pe_vwap":      sig.pe_vwap,
            "spot_vwap":    sig.spot_vwap,
            "ce_entry":     sig.ce_entry,
            "pe_entry":     sig.pe_entry,
            "ce_target1":   sig.ce_target1,
            "ce_target2":   sig.ce_target2,
            "pe_target1":   sig.pe_target1,
            "pe_target2":   sig.pe_target2,
            "spot_orb_high": sig.spot_orb_high,
            "spot_orb_low":  sig.spot_orb_low,
            "sl_price":      sig.sl_price,
            "exit_price":    sig.exit_price,
            "pnl_pts":       sig.pnl_pts,
            "booked_pct":    sig.booked_pct,
        }
