import json
from types import SimpleNamespace

import pytest

import market.pick_debate as pd_mod
from market.llm import LLMError

PICK = {"symbol": "HDFCBANK", "name": "HDFC Bank Ltd.", "side": "LONG", "signal": "BUY", "score": 85,
        "price": 866.5, "change_pct": -0.51, "trend": "bull", "bias_ma5": 0.05, "volume_pace": 0.7,
        "entry": 866.5, "stop": 860.15, "target": 879.2,
        "reasons": ["MA5 > MA10 > MA20 (bull)", "Holding MA5 support"], "risks": []}
REPLY = {"bull": ["Trend aligned", "Holding support", "Quiet pullback"], "bear": ["Volume is light", "Down today"],
         "verdict": "WAIT", "confidence": 140, "summary": "Decent trend, weak volume.", "invalidation": "Close below 860"}


def fake_post(content, calls=None):
    def post(url, json, headers, timeout):
        if calls is not None:
            calls.append(json)
        return SimpleNamespace(status_code=200, json=lambda: {"choices": [{"message": {"content": content}}]})
    return post


@pytest.fixture(autouse=True)
def model(monkeypatch):
    monkeypatch.setenv("SCREENER_LLM_MODEL", "test-model")
    monkeypatch.setenv("SCREENER_LLM_BASE_URL", "http://localhost:11434/v1")
    pd_mod._cache.clear()


def test_debate_validates_reply_and_caches_it():
    calls, clock = [], [0.0]
    post = fake_post(json.dumps(REPLY), calls)
    out = pd_mod.debate(PICK, {"cues": "Mixed (score 3 of 12)", "qlib": "percentile 72.5"}, post=post, now=lambda: clock[0])
    assert (out["verdict"], out["confidence"], out["cached"]) == ("wait", 100, False)
    assert out["bull"][0] == "Trend aligned" and out["model"] == "test-model"
    prompt = calls[0]["messages"][1]["content"]
    assert "Entry ₹866.5, stop ₹860.15" in prompt and "Mixed (score 3 of 12)" in prompt and "percentile 72.5" in prompt
    assert pd_mod.debate(PICK, post=post, now=lambda: clock[0])["cached"] is True
    clock[0] = pd_mod.CACHE_SECONDS + 1
    pd_mod.debate(PICK, post=post, now=lambda: clock[0])
    assert len(calls) == 2


def test_bad_replies_and_missing_model_are_errors(monkeypatch):
    with pytest.raises(LLMError, match="verdict"):
        pd_mod.debate(PICK, post=fake_post(json.dumps({**REPLY, "verdict": "buy now"})))
    with pytest.raises(LLMError, match="bear"):
        pd_mod.debate(PICK, post=fake_post(json.dumps({**REPLY, "bear": []})))
    with pytest.raises(LLMError, match="JSON"):
        pd_mod.debate(PICK, post=fake_post("I think you should buy"))
    monkeypatch.delenv("SCREENER_LLM_MODEL")
    with pytest.raises(LLMError, match="No AI model configured"):
        pd_mod.debate(PICK)


def test_route_uses_the_servers_pick_and_reports_errors(monkeypatch):
    from dashboard.app import create_app

    class FakePicker:
        def snapshot(self):
            return {"market_open": True, "longs": [PICK], "shorts": []}

    seen = {}

    def fake_debate(pick, context):
        seen.update(pick=pick, context=context)
        return {"verdict": "take"}

    monkeypatch.setattr(pd_mod, "debate", fake_debate)
    app = create_app(india_market=SimpleNamespace(snapshot=lambda: {}, quotes=lambda: {}), heatmap=object(),
                     picker=FakePicker())
    client = app.test_client()
    res = client.post("/api/picks/debate", json={"symbol": "hdfcbank", "side": "LONG", "entry": 1})
    assert res.status_code == 200 and seen["pick"]["entry"] == 866.5      # the browser can't change the figures
    assert seen["context"]["market_open"] is True
    assert client.post("/api/picks/debate", json={"symbol": "TCS", "side": "LONG"}).status_code == 404

    def no_model(pick, context):
        raise LLMError("No AI model configured")
    monkeypatch.setattr(pd_mod, "debate", no_model)
    res = client.post("/api/picks/debate", json={"symbol": "HDFCBANK", "side": "LONG"})
    assert res.status_code == 503 and "No AI model" in res.get_json()["error"]
    remote = client.post("/api/picks/debate", json={"symbol": "HDFCBANK", "side": "LONG"},
                         environ_base={"REMOTE_ADDR": "203.0.113.9"})
    assert remote.status_code == 403
    assert "data-debate" in client.get("/picks").get_data(as_text=True)
