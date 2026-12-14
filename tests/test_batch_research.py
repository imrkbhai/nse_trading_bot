import json
import threading
import time

import pytest

from dashboard.tradingagents import TradingAgentsBusy, TradingAgentsRunner
from market.batch_research import BatchResearchService, build_question


class FakeRunner:
    """Behaves like TradingAgentsRunner: start() returns an id, get() reports the run's state."""

    def __init__(self, fail=(), busy_first=0):
        self.fail, self.busy_left, self.questions, self.runs = set(fail), busy_first, [], {}
        self.release = threading.Event()
        self.release.set()
        self.entered = threading.Event()

    validate_request = staticmethod(TradingAgentsRunner.validate_request)

    def status(self):
        return {"available": True, "message": "ready"}

    def start(self, body):
        if self.busy_left:
            self.busy_left -= 1
            raise TradingAgentsBusy("busy")
        self.entered.set()
        self.release.wait(2)
        q = body["question"]
        self.questions.append(q)
        sym = q.split()[1]
        run_id = f"r{len(self.runs)}"
        self.runs[run_id] = ({"status": "failed", "error": "provider error"} if sym in self.fail else
                             {"status": "completed", "answer": f"Report on {sym}", "sources": ["src"], "notice": None})
        return {"id": run_id}

    def get(self, run_id):
        return dict(self.runs[run_id])


def wait_done(svc, batch_id, timeout=3):
    # Finished means the worker has also written its final index.json and released the batch.
    end = time.time() + timeout
    while time.time() < end:
        if svc.get(batch_id)["state"] != "running" and svc.active() is None:
            return svc.get(batch_id)
        time.sleep(0.01)
    raise AssertionError("batch did not finish")


def test_batch_runs_each_stock_saves_reports_and_records_failures(tmp_path):
    runner = FakeRunner(fail={"TCS"}, busy_first=2)
    svc = BatchResearchService(runner, base_dir=tmp_path, poll=0, sleep=lambda s: None)
    batch = svc.start([{"symbol": "NSE:RELIANCE-EQ"}, {"symbol": "tcs"}, {"symbol": "RELIANCE"}, {"symbol": "../x"},
                       {"symbol": "HDFCBANK", "side": "LONG", "entry": 866.5, "stop": 860.15, "target": 879.2}],
                      "test", "symbols")
    assert [i["symbol"] for i in batch["items"]] == ["RELIANCE", "TCS", "HDFCBANK"]   # cleaned and de-duplicated
    done = wait_done(svc, batch["id"])
    assert done["state"] == "done"
    assert [i["status"] for i in done["items"]] == ["completed", "failed", "completed"]
    assert done["items"][1]["error"] == "provider error"
    assert svc.report(batch["id"], "RELIANCE")["answer"] == "Report on RELIANCE"
    assert svc.report(batch["id"], "TCS") is None
    assert "intraday long near ₹866.5, stop ₹860.15, target ₹879.2" in runner.questions[2]
    assert svc.list()[0]["completed"] == 2 and svc.active() is None
    with pytest.raises(ValueError):
        svc.report("../../etc", "x")


def test_cancel_stops_after_the_current_stock_and_restart_marks_interrupted(tmp_path):
    runner = FakeRunner()
    runner.release.clear()
    svc = BatchResearchService(runner, base_dir=tmp_path, poll=0, sleep=lambda s: None)
    batch = svc.start([{"symbol": s} for s in ("A1", "B2", "C3")], "t", "symbols")
    with pytest.raises(RuntimeError, match="already running"):
        svc.start([{"symbol": "D4"}], "t", "symbols")
    assert runner.entered.wait(2)                 # the first stock has been submitted
    assert svc.cancel(batch["id"])
    runner.release.set()
    done = wait_done(svc, batch["id"])
    assert done["state"] == "cancelled"
    assert [i["status"] for i in done["items"]] == ["completed", "skipped", "skipped"]

    stuck = dict(done, state="running", items=[{"symbol": "X1", "status": "running"}])
    (tmp_path / done["id"] / "index.json").write_text(json.dumps(stuck), encoding="utf-8")
    again = BatchResearchService(runner, base_dir=tmp_path)
    assert again.get(done["id"])["state"] == "interrupted"
    assert again.get(done["id"])["items"][0]["status"] == "skipped"


def test_question_without_a_plan():
    q = build_question({"symbol": "INFY", "note": "Qlib research rank 3"})
    assert q.startswith("Research INFY (NSE India, INFY.NS). Context: Qlib research rank 3.")
    assert "to this trade" not in q


def test_routes(monkeypatch, tmp_path):
    import market.batch_research as br
    from dashboard.app import create_app

    monkeypatch.setattr(br.BatchResearchService, "start",
                        lambda self, items, title, source, analysis_type="company":
                        {"id": "abcdefabcdef", "title": title, "items": items, "source": source})
    client = create_app().test_client()
    old = client.get("/research-batch")
    assert old.status_code == 302 and old.headers["Location"] == "/ai-research?mode=batch"
    page = client.get("/ai-research?mode=batch").get_data(as_text=True)
    assert 'data-mode="batch"' in page and 'id="startBtn"' in page
    market = client.get("/market").get_data(as_text=True)
    assert 'href="/ai-research"' in market and 'href="/research-batch"' not in market
    res = client.post("/api/research/batches", json={"source": "symbols", "symbols": "reliance, tcs"})
    assert res.status_code == 202 and [i["symbol"] for i in res.get_json()["items"]] == ["reliance", "tcs"]
    assert client.post("/api/research/batches", json={"source": "weird"}).status_code == 400
    remote = {"REMOTE_ADDR": "203.0.113.9"}
    assert client.get("/api/research/batches", environ_base=remote).status_code == 403
    assert client.post("/api/research/batches", json={"source": "symbols"}, environ_base=remote).status_code == 403
    assert client.get("/api/research/batches/notanid").status_code == 404
