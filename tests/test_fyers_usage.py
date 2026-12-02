import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from data import fyers_usage
from data.fyers_client import CountingFyers


class FakeModel:
    token = "abc"

    def history(self, data):
        return {"s": "ok", "candles": []}

    def quotes(self, data):
        return {"s": "error", "message": "You've reached the Standard plan limit of 5,000 requests/day."}


class FyersUsageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "usage.json"
        fyers_usage.load(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_counts_calls_and_passes_through(self):
        f = CountingFyers(FakeModel())
        self.assertEqual(f.history(data={})["s"], "ok")
        f.history(data={})
        self.assertEqual(f.token, "abc")   # plain attributes are not counted
        snap = fyers_usage.snapshot()
        self.assertEqual((snap["count"], snap["limit"], snap["limit_hit"]), (2, 5000, False))

    def test_daily_limit_reply_marks_limit_hit_and_saves(self):
        CountingFyers(FakeModel()).quotes(data={})
        self.assertTrue(fyers_usage.snapshot()["limit_hit"])
        self.assertTrue(json.loads(self.path.read_text())["limit_hit"])

    def test_count_survives_restart_same_day_only(self):
        f = CountingFyers(FakeModel())
        for _ in range(fyers_usage.SAVE_EVERY):
            f.history(data={})
        fyers_usage.load(self.path)
        self.assertEqual(fyers_usage.snapshot()["count"], fyers_usage.SAVE_EVERY)
        tomorrow = (datetime.now(fyers_usage._IST) + timedelta(days=1)).date().isoformat()
        with mock.patch.object(fyers_usage, "_today", return_value=tomorrow):
            self.assertEqual(fyers_usage.snapshot()["count"], 0)

    def test_health_reports_usage(self):
        from dashboard.app import create_app
        CountingFyers(FakeModel()).history(data={})
        body = create_app(india_market=None, global_market=object()).test_client().get("/api/health").get_json()
        self.assertEqual(body["fyers_usage"]["count"], 1)
