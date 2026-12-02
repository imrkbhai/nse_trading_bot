"""Telegram notification — formatted signal alerts."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import TYPE_CHECKING

import telegram
from telegram.constants import ParseMode

if TYPE_CHECKING:
    from signals.signal_engine import Signal

logger = logging.getLogger(__name__)

_EMOJI = {"BUY": "🟢", "SELL": "🔴", "NEUTRAL": "⚪"}


class TelegramNotifier:
    def __init__(self, bot_token: str, chat_id: str):
        self._enabled = bool(bot_token and bot_token != "your_bot_token_here" and chat_id)
        self.chat_id = chat_id
        if self._enabled:
            self.bot = telegram.Bot(token=bot_token)
        else:
            self.bot = None
            logging.getLogger(__name__).info("Telegram disabled — running in dashboard-only mode")

    # ── Public sync wrappers ─────────────────────────────────────────────────

    def notify(self, signal: "Signal"):
        """Send a signal alert (blocking)."""
        if not self._enabled:
            return
        try:
            asyncio.run(self._send_signal(signal))
        except Exception as exc:
            logger.error(f"Telegram notify failed: {exc}")

    def notify_text(self, text: str):
        """Send a plain text message."""
        if not self._enabled:
            return
        try:
            asyncio.run(self._send_text(text))
        except Exception as exc:
            logger.error(f"Telegram text notify failed: {exc}")

    def notify_summary(self, total: int, buy: int, sell: int, elapsed: float):
        if not self._enabled:
            return
        text = (
            f"📊 *Scan Complete*\n"
            f"Scanned: {total} symbols in {elapsed:.1f}s\n"
            f"🟢 BUY: {buy}  🔴 SELL: {sell}"
        )
        self.notify_text(text)

    # ── Async internals ──────────────────────────────────────────────────────

    async def _send_signal(self, signal: "Signal"):
        emoji = _EMOJI.get(signal.signal, "⚪")
        reasons_str = "\n  • " + "\n  • ".join(signal.reasons) if signal.reasons else "—"

        msg = (
            f"{emoji} *{signal.signal} SIGNAL — {signal.symbol}*\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"💰 Price : ₹{signal.price:,.2f}\n"
            f"🎯 Target : ₹{signal.target:,.2f}\n"
            f"🛑 SL     : ₹{signal.stop_loss:,.2f}\n"
            f"📐 ATR    : ₹{signal.atr_value:.2f}\n"
            f"📈 RSI    : {signal.rsi_value:.1f}\n"
            f"📊 Volume : {signal.volume_ratio:.1f}x avg\n"
            f"🧠 Confidence: *{signal.confidence:.1f}%*\n"
            f"📋 Reasons:{reasons_str}\n"
            f"🕐 {datetime.now().strftime('%d-%b %H:%M:%S')}"
        )
        await self.bot.send_message(
            chat_id=self.chat_id, text=msg, parse_mode=ParseMode.MARKDOWN
        )

    async def _send_text(self, text: str):
        await self.bot.send_message(
            chat_id=self.chat_id, text=text, parse_mode=ParseMode.MARKDOWN
        )
