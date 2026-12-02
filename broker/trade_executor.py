"""Trade executor — places orders with risk-based position sizing."""
from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from data.zerodha_client import ZerodhaClient
    from signals.signal_engine import Signal

logger = logging.getLogger(__name__)


class TradeExecutor:
    def __init__(self, client: "ZerodhaClient", config):
        self.client = client
        self.config = config

    def execute(self, signal: "Signal") -> Optional[str]:
        """
        Place a market order + stop-loss order for a signal.
        Returns the entry order ID, or None if disabled / failed.
        """
        if not self.config.AUTO_TRADE_ENABLED:
            logger.info(f"[DRY-RUN] Would trade: {signal.signal} {signal.symbol} @ {signal.price}")
            return None

        qty = self._position_size(signal)
        if qty <= 0:
            logger.warning(f"Skipping {signal.symbol} — qty = 0 (price too high for budget)")
            return None

        # Entry order
        entry_id = self.client.place_market_order(signal.symbol, signal.signal, qty)
        if not entry_id:
            return None

        # Stop-loss order (opposite side)
        sl_action = "SELL" if signal.signal == "BUY" else "BUY"
        sl_trigger = signal.stop_loss
        sl_price = round(
            sl_trigger * (0.995 if sl_action == "SELL" else 1.005), 2
        )
        self.client.place_sl_order(
            signal.symbol, sl_action, qty, sl_trigger, sl_price
        )

        logger.info(
            f"Trade: {signal.signal} {signal.symbol} qty={qty} "
            f"SL={signal.stop_loss} Target={signal.target} Entry={entry_id}"
        )
        return entry_id

    def _position_size(self, signal: "Signal") -> int:
        """Risk-based position sizing: risk MAX_TRADE_AMOUNT / trade."""
        risk_per_share = abs(signal.price - signal.stop_loss)
        if risk_per_share <= 0:
            return 0
        # Quantity such that max loss = MAX_TRADE_AMOUNT * 10% per trade
        max_risk_inr = self.config.MAX_TRADE_AMOUNT * 0.10
        qty_by_risk = math.floor(max_risk_inr / risk_per_share)
        # Also cap by total capital
        qty_by_capital = math.floor(self.config.MAX_TRADE_AMOUNT / signal.price)
        return max(1, min(qty_by_risk, qty_by_capital))
