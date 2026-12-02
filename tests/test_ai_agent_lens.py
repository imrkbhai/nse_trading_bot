import json
import unittest
from pathlib import Path

from alerts.ai_agent_lens import PacketError, parse_packet
from storage.ai_agent_lens_store import AIAgentLensStore


ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "third_party" / "tradingview-indicator-for-ai-agents" / "examples" / "sample_packet.json"


class AIAgentLensPacketTests(unittest.TestCase):
    def setUp(self):
        self.packet = json.loads(SAMPLE.read_text(encoding="utf-8"))

    def test_parses_sample_and_removes_webhook_token(self):
        self.packet["token"] = "do-not-store"
        parsed = parse_packet(self.packet)
        self.assertEqual((parsed["schema"], parsed["event"], parsed["symbol"]),
                         ("ai-agent-lens/v1", "LONG_SETUP", "BINANCE:HYPEUSDT.P"))
        self.assertEqual(parsed["time"], "2026-11-13T09:00:00Z")
        self.assertNotIn("token", parsed["packet"])

    def test_rejects_bad_schema_time_and_candle(self):
        bad_schema = dict(self.packet, schema="ai-agent-lens/v2")
        with self.assertRaises(PacketError):
            parse_packet(bad_schema)
        bad_time = dict(self.packet, time="2026-11-13T09:00:00")
        with self.assertRaises(PacketError):
            parse_packet(bad_time)
        bad_candle = dict(self.packet, candle={**self.packet["candle"], "high": 1})
        with self.assertRaises(PacketError):
            parse_packet(bad_candle)
        bad_event = dict(self.packet, event=[])
        with self.assertRaises(PacketError):
            parse_packet(bad_event)
        huge_price = dict(self.packet, candle={**self.packet["candle"], "close": 10**1000})
        with self.assertRaises(PacketError):
            parse_packet(huge_price)

    def test_deduplicates_by_symbol_timeframe_event_and_candle_time(self):
        store = AIAgentLensStore(":memory:")
        try:
            first, inserted = store.add(parse_packet(self.packet))
            second_packet = dict(self.packet, time="2026-11-13T09:00:00+00:00")
            second, inserted_again = store.add(parse_packet(second_packet))
            distinct_event, inserted_event = store.add(parse_packet(dict(self.packet, event="BAR_CLOSE")))
            self.assertTrue(inserted)
            self.assertFalse(inserted_again)
            self.assertTrue(inserted_event)
            self.assertEqual(first, second)
            self.assertNotEqual(first, distinct_event)
            self.assertEqual(len(store.list()), 2)
            self.assertEqual(store.get(first)["packet"]["event"], "LONG_SETUP")
        finally:
            store.close()
